# Cloud Chat

**Real-Time Cloud-Based Messaging Application**

## About the Project

Cloud Chat is a web-based messaging application developed using Django and MySQL. It allows users to communicate through private messages in real time.

The application is deployed on AWS EC2 with a secure HTTPS connection.

## Technologies Used

- **Backend:** Python, Django
- **Frontend:** HTML, CSS, JavaScript
- **Database:** MySQL
- **Real-Time Communication:** Django Channels, WebSocket, Redis
- **Application Server:** Daphne
- **Web Server:** Nginx
- **Cloud Platform:** AWS EC2, AWS S3, AWS IAM
- **Operating System:** Ubuntu 24.04
- **Version Control:** Git, GitHub

## Key Features

- User Registration and Authentication
- Private Real-Time Messaging
- Online and Offline Status
- Last Seen Information
- Typing Indicator
- Message Read Receipts
- Message Deletion
- Image Sharing
- Reply to Messages
- Emoji Support

## Application Screenshots

### AWS Deployment
![Image Sharing](screenshots/aws_implemtetion.png)

### Login Page
![Login Page](screenshots/login_page.png)

### Chat Interface
![Chat Interface](screenshots/home_page.png)

### Real-Time Messaging
![Real-Time Messaging](screenshots/chating_2.png)

Deployed the application on AWS EC2 using Ubuntu 24.04.

- EC2 – Application hosting
- S3 – Media storage
- IAM – Access management
- Nginx – Reverse proxy
- Daphne – Django application server
- Redis – Real-time communication
- MySQL – Database
- DuckDNS – Domain configuration
- Let's Encrypt – HTTPS security

## Challenges and Solutions

1. **Database Connection:** Configured MySQL and environment variables to establish the database connection.

2. **Real-Time Communication:** Used Django Channels, WebSocket and Redis to enable instant messaging.

3. **Server Configuration:** Configured Daphne and systemd to run the application in the background.

4. **Nginx Configuration:** Fixed server configuration conflicts and configured the reverse proxy.

5. **Domain and HTTPS:** Configured the domain and enabled HTTPS using Certbot and Let's Encrypt.

## Future Improvements

- Automated database backups
- High availability and disaster recovery
- Application monitoring
- Performance and security improvements
